import os
import re
import html
import uuid
import random
import threading
import unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from telegram import Update, BotCommand, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

from db_compat import connect_db

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "7782451083"))  # NGuess owner Telegram ID
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing. Add it in Railway > Variables.")

DB = connect_db()

ROUND_SECONDS = 5 * 60
NORMAL_REWARD = 50
STREAK_MILESTONE = 50
STREAK_BONUS = 3000

# One active round per group, shared by all users in that group.
active_rounds = {}
# Per-admin character-add wizard: (chat_id, user_id) -> state.
pending_adds = {}



WELCOME_TEXT = (
    "🎮 <b>WELCOME TO NGUESS!</b>\\n\\n"
    "The ultimate Anime Character Guessing Game!\\n\\n"
    "✨ Guess your favourite anime characters from images.\\n"
    "💰 Earn 50 coins for every correct answer.\\n"
    "🔥 Build your streak and unlock bonus rewards.\\n"
    "🏆 Challenge your friends and become the ultimate champion!\\n\\n"
    "⚡ Ready to test your anime knowledge?\\n\\n"
    "👇 <b>Use the buttons below to explore NGuess!</b>"
)

HELP_TEXT = (
    "🎭 <b>NGUESS HELP</b>\\n\\n"
    "/nguess — Start the guessing game in a group\\n"
    "/streak — Check your current streak\\n"
    "/nghelp — Show commands and game rules\\n"
    "/addchar — Add a character (owner only)\\n"
    "/canceladd — Cancel character adding\\n\\n"
    "Reply to the current character photo with its name.\\n"
    "✅ Correct answer: +50 coins\\n"
    "🏆 Every 50-streak milestone: +3,000 bonus coins\\n"
    "❌ Wrong answer resets your streak. A timeout does not."
)


def start_keyboard(bot_username):
    add_group_url = f"https://t.me/{bot_username}?startgroup=true"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📢 Updates", url="https://t.me/CharacterCatcherUpdates"),
            InlineKeyboardButton("🛠 Support", url="https://t.me/+MUppB2IOuARhNGE1"),
        ],
        [
            InlineKeyboardButton("❓ Help", callback_data="nguess_help"),
            InlineKeyboardButton("➕ Add Me To Your Group", url=add_group_url),
        ],
    ])


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bot_username = context.bot.username
    await update.effective_message.reply_text(
        WELCOME_TEXT,
        parse_mode="HTML",
        reply_markup=start_keyboard(bot_username),
        disable_web_page_preview=True,
    )


async def start_button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.data == "nguess_help":
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("⬅️ Back", callback_data="nguess_home")
        ]])
        await query.edit_message_text(
            HELP_TEXT,
            parse_mode="HTML",
            reply_markup=keyboard,
            disable_web_page_preview=True,
        )
    elif query.data == "nguess_home":
        await query.edit_message_text(
            WELCOME_TEXT,
            parse_mode="HTML",
            reply_markup=start_keyboard(context.bot.username),
            disable_web_page_preview=True,
        )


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
    # Keep NGuess photos separate from Waifu Bot's characters table. Telegram
    # file_ids belong to the bot that uploaded them; old Waifu IDs are unusable.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS nguess_characters (
            id BIGSERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            image_file_id TEXT NOT NULL,
            added_by BIGINT
        )
    """)
    db.commit()


def normalize_answer(value):
    value = unicodedata.normalize("NFKD", value or "")
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = value.casefold()
    return "".join(ch for ch in value if ch.isalnum())


def get_random_characters(limit=5):
    # Only use photos uploaded directly to NGuess. The Waifu Bot's Telegram
    # file_ids belong to a different bot and cannot be reused here.
    db = get_db()
    cur = db.cursor()
    cur.execute("""
        SELECT id, name, image_file_id
        FROM nguess_characters
        WHERE name IS NOT NULL
          AND TRIM(name) <> ''
          AND image_file_id IS NOT NULL
          AND TRIM(image_file_id) <> ''
        ORDER BY RANDOM()
        LIMIT ?
    """, (limit,))
    return cur.fetchall()


def is_correct_answer(guess, answer):
    """Accept the full character name or any individual name part."""
    normalized_guess = normalize_answer(guess)
    normalized_answer = normalize_answer(answer)
    if not normalized_guess:
        return False
    if normalized_guess == normalized_answer:
        return True
    name_parts = [normalize_answer(part) for part in (answer or '').split()]
    return normalized_guess in name_parts


def is_owner(update: Update):
    user = update.effective_user
    return bool(user and user.id == OWNER_ID)


async def addchar_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if not is_owner(update):
        await message.reply_text("⛔ Only the NGuess owner can add characters.")
        return
    pending_adds[(chat.id, user.id)] = {"step": "photo"}
    await message.reply_text(
        "➕ Send the character's photo now.\n"
        "After that, send only the character's name.\n"
        "Use /canceladd to cancel."
    )


async def cancel_addchar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    key = (update.effective_chat.id, update.effective_user.id)
    if pending_adds.pop(key, None):
        await update.effective_message.reply_text("Character adding cancelled.")
    else:
        await update.effective_message.reply_text("No character addition is in progress.")


async def receive_addchar_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    key = (chat.id, user.id)
    state = pending_adds.get(key)
    if not state or state.get("step") != "photo":
        return
    if not is_owner(update):
        pending_adds.pop(key, None)
        return
    photo = message.photo[-1]
    state["file_id"] = photo.file_id
    state["step"] = "name"
    await message.reply_text("✅ Photo received! Now send only the character's name.")


async def save_addchar_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    key = (chat.id, user.id)
    state = pending_adds.get(key)
    if not state or state.get("step") != "name":
        return False
    if not is_owner(update):
        pending_adds.pop(key, None)
        return True

    name = (message.text or "").strip()
    if not name or len(name) > 100:
        await message.reply_text("Please send a valid character name (1–100 characters).")
        return True

    db = get_db()
    cur = db.cursor()
    cur.execute(
        "INSERT INTO nguess_characters (name, image_file_id, added_by) VALUES (?, ?, ?)",
        (name, state["file_id"], user.id),
    )
    db.commit()
    pending_adds.pop(key, None)
    await message.reply_text(
        f"✅ Character added successfully!\n🎭 Name: {html.escape(name)}\n"
        "This character can now appear in NGuess."
    )
    return True


async def spawn_round(chat_id, context):
    if chat_id in active_rounds:
        return

    characters = get_random_characters()
    if not characters:
        await context.bot.send_message(
            chat_id=chat_id,
            text="No characters with saved images found. The NGuess owner can add one with /addchar.",
        )
        return

    caption = (
        "🎭 NGUESS — GUESS THE CHARACTER!\n\n"
        "Reply to this photo with the character's name.\n"
        "🏆 First correct answer: +50 coins\n"
        "⏳ Time limit: 5 minutes"
    )

    # Try at most five NGuess-owned uploads. Never loop through the whole
    # Waifu database: that caused hundreds of invalid sends and Telegram flood limits.
    message = None
    for character_id, character_name, image_file_id in characters:
        try:
            message = await context.bot.send_photo(
                chat_id=chat_id,
                photo=image_file_id,
                caption=caption,
            )
            break
        except Exception as exc:
            error_text = str(exc).casefold()
            print(f"NGuess skipped own image {character_id}: {exc}")
            # Telegram has rate-limited the bot; stop immediately instead of
            # making more requests and extending the cooldown.
            if "flood control" in error_text or "retry in" in error_text:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text="⏳ Telegram is temporarily limiting image sends. Please try /nguess again in a little while.",
                )
                return

    if message is None:
        await context.bot.send_message(
            chat_id=chat_id,
            text="⚠️ NGuess couldn't send any saved photos. Add fresh images using /addchar.",
        )
        return

    round_id = uuid.uuid4().hex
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

    try:
        if not message or not chat:
            return

        if chat.type not in ("group", "supergroup"):
            await message.reply_text("Add NGuess to a group and use /nguess there.")
            return

        if chat.id in active_rounds:
            await message.reply_text(
                "⚡ NGuess is already running in this group. "
                "Reply to the current character photo!"
            )
            return

        # Start immediately by sending the first character photo.
        await spawn_round(chat.id, context)

    except Exception as exc:
        import traceback
        traceback.print_exc()
        try:
            await message.reply_text(
                "⚠️ NGuess couldn't start because of an internal error. "
                "Please check the Railway deploy logs."
            )
        except Exception:
            pass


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

    guess = message.text or ""
    answer = current["answer"]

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

    if not is_correct_answer(guess, answer):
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

    # Spawn the next character immediately after the correct-answer message.
    await spawn_round(chat.id, context)


async def spawn_next_round(context: ContextTypes.DEFAULT_TYPE):
    chat_id = context.job.data["chat_id"]
    if chat_id not in active_rounds:
        await spawn_round(chat_id, context)


async def handle_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Character name entry takes priority over game guesses.
    if await save_addchar_name(update, context):
        return
    await handle_guess(update, context)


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
        "/nghelp — Show this help\n"
        "/addchar — Add a character (NGuess owner only)\n"
        "/canceladd — Cancel character adding\n\n"
        "Reply to the current character photo with its name.\n"
        "Correct: +50 coins. Every 50-streak milestone: +3,000 bonus coins.\n"
        "Wrong answer resets your streak. A timeout does not reset anyone's streak."
    )


async def post_init(application: Application):
    await application.bot.set_my_commands([
        BotCommand("nguess", "Start NGuess in this group"),
        BotCommand("streak", "Check your NGuess streak"),
        BotCommand("nghelp", "NGuess help"),
        BotCommand("addchar", "Add a character (owner only)"),
        BotCommand("canceladd", "Cancel adding a character"),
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

    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CallbackQueryHandler(start_button_callback, pattern=r"^nguess_(help|home)$"))
    application.add_handler(CommandHandler("nguess", start_game))
    application.add_handler(CommandHandler("streak", streak_command))
    application.add_handler(CommandHandler("nghelp", help_command))
    application.add_handler(CommandHandler("addchar", addchar_command))
    application.add_handler(CommandHandler("canceladd", cancel_addchar))
    application.add_handler(MessageHandler(filters.PHOTO, receive_addchar_photo))
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_message)
    )

    print("NGuess started.")
    application.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
