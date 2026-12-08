import asyncio
import hashlib
import hmac
import os
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
DAILY_LIMIT = 2
MAX_VIDEO_SEC = 5 * 60
REPORTS_TO_DELETE = 3

db = sqlite3.connect("bot.db", isolation_level=None)
db.executescript("""
CREATE TABLE IF NOT EXISTS users (chat_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS posts (id INTEGER PRIMARY KEY AUTOINCREMENT,
    author TEXT, day TEXT, deleted INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS copies (post_id INTEGER, chat_id INTEGER, message_id INTEGER);
CREATE TABLE IF NOT EXISTS reports (post_id INTEGER, reporter TEXT,
    UNIQUE (post_id, reporter));
CREATE TABLE IF NOT EXISTS banned (author TEXT PRIMARY KEY);
""")

dp = Dispatcher()


def anon(user_id: int) -> str:
    """Замість ID автора в постах зберігається лише хеш."""
    return hmac.new(TOKEN.encode(), str(user_id).encode(), hashlib.sha256).hexdigest()


def button(text: str, data: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=text, callback_data=data)]]
    )


@dp.message(CommandStart(), F.chat.type == "private")
async def start(message: Message):
    db.execute("INSERT OR IGNORE INTO users VALUES (?)", (message.chat.id,))
    await message.answer(
        "Привіт! Надішли фото або відео (до 5 хв), і його анонімно отримають усі "
        f"користувачі бота. Ліміт: {DAILY_LIMIT} на день.\n"
        "Заборонений та чужий особистий контент надсилати не можна.\n"
        "/stop — відписатися."
    )


@dp.message(Command("stop"), F.chat.type == "private")
async def stop(message: Message):
    db.execute("DELETE FROM users WHERE chat_id = ?", (message.chat.id,))
    await message.answer("Ти відписався. /start — повернутися.")


async def send_copy(bot: Bot, chat_id: int, source: Message, post_id: int):
    for _ in range(3):
        try:
            # copy_message не показує відправника; підпис прибирається
            sent = await bot.copy_message(
                chat_id, source.chat.id, source.message_id,
                caption="", reply_markup=button("🚩 Поскаржитися", f"report:{post_id}"),
            )
            db.execute("INSERT INTO copies VALUES (?, ?, ?)",
                       (post_id, chat_id, sent.message_id))
            return
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after)
        except TelegramForbiddenError:
            db.execute("DELETE FROM users WHERE chat_id = ?", (chat_id,))
            return
        except TelegramAPIError:
            return


@dp.message(F.chat.type == "private", F.photo | F.video)
async def media(message: Message, bot: Bot):
    author = anon(message.from_user.id)
    if db.execute("SELECT 1 FROM banned WHERE author = ?", (author,)).fetchone():
        await message.answer("Тебе заблоковано.")
        return
    if message.video and message.video.duration > MAX_VIDEO_SEC:
        await message.answer("Відео задовге: максимум 5 хвилин.")
        return

    # Між перевіркою ліміту і записом немає await, тому ліміт не обійти
    day = datetime.now(ZoneInfo("Europe/Kyiv")).date().isoformat()
    used = db.execute("SELECT COUNT(*) FROM posts WHERE author = ? AND day = ?",
                      (author, day)).fetchone()[0]
    if used >= DAILY_LIMIT:
        await message.answer("Ліміт на сьогодні вичерпано. Приходь завтра.")
        return
    post_id = db.execute("INSERT INTO posts (author, day) VALUES (?, ?)",
                         (author, day)).lastrowid
    db.execute("INSERT OR IGNORE INTO users VALUES (?)", (message.chat.id,))
    await message.answer(f"Прийнято ✅ Залишилось на сьогодні: {DAILY_LIMIT - used - 1}")

    users = db.execute("SELECT chat_id FROM users WHERE chat_id != ?",
                       (message.chat.id,)).fetchall()
    for (chat_id,) in users:
        if db.execute("SELECT deleted FROM posts WHERE id = ?", (post_id,)).fetchone()[0]:
            break
        await send_copy(bot, chat_id, message, post_id)
        await asyncio.sleep(0.05)  # щоб не впертися в ліміти Telegram


async def delete_post(bot: Bot, post_id: int):
    db.execute("UPDATE posts SET deleted = 1 WHERE id = ?", (post_id,))
    rows = db.execute("SELECT chat_id, message_id FROM copies WHERE post_id = ?",
                      (post_id,)).fetchall()
    for chat_id, message_id in rows:
        try:
            await bot.delete_message(chat_id, message_id)
        except TelegramAPIError:
            pass
        await asyncio.sleep(0.05)


@dp.callback_query(F.data.startswith("report:"))
async def report(call: CallbackQuery, bot: Bot):
    post_id = int(call.data.split(":")[1])
    new = db.execute("INSERT OR IGNORE INTO reports VALUES (?, ?)",
                     (post_id, anon(call.from_user.id))).rowcount
    await call.answer("Скаргу прийнято" if new else "Ти вже скаржився")
    if not new:
        return
    count = db.execute("SELECT COUNT(*) FROM reports WHERE post_id = ?",
                       (post_id,)).fetchone()[0]
    if count == 1:
        try:
            await bot.copy_message(
                ADMIN_ID, call.message.chat.id, call.message.message_id,
                reply_markup=button("⛔ Видалити і забанити", f"ban:{post_id}"),
            )
        except TelegramAPIError as e:
            print("Не вдалося надіслати скаргу адміну:", e)
    if count == REPORTS_TO_DELETE:
        await delete_post(bot, post_id)


@dp.callback_query(F.data.startswith("ban:"))
async def ban(call: CallbackQuery, bot: Bot):
    if call.from_user.id != ADMIN_ID:
        return
    post_id = int(call.data.split(":")[1])
    row = db.execute("SELECT author FROM posts WHERE id = ?", (post_id,)).fetchone()
    if row:
        db.execute("INSERT OR IGNORE INTO banned VALUES (?)", row)
    await call.answer("Готово")
    await delete_post(bot, post_id)


@dp.message(F.chat.type == "private")
async def other(message: Message):
    await message.answer("Я приймаю тільки фото або відео.")


async def main():
    await dp.start_polling(Bot(TOKEN))


if __name__ == "__main__":
    asyncio.run(main())
