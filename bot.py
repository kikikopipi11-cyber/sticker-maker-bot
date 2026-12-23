
import os
import time
import uuid
import sqlite3
import logging
import subprocess
from pathlib import Path

from PIL import Image
from dotenv import load_dotenv
from telegram import Update, InputFile, InputSticker, LabeledPrice
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    PreCheckoutQueryHandler,
    ContextTypes,
    filters
)

# ---------------- НАСТРОЙКИ ----------------

load_dotenv()

TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "6019969771"))

DB = "balances.db"
UPLOADS = Path("uploads")
UPLOADS.mkdir(exist_ok=True)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


# ---------------- БАЗА ДАННЫХ ----------------

def init_db():
    with sqlite3.connect(DB) as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                credits INTEGER NOT NULL DEFAULT 3
            )
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS pending_payments (
                payload TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                tokens INTEGER NOT NULL,
                stars INTEGER NOT NULL
            )
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS payments (
                charge_id TEXT PRIMARY KEY,
                payload TEXT UNIQUE,
                user_id INTEGER,
                tokens INTEGER,
                stars INTEGER
            )
        """)


def ensure_user(uid):
    if uid == ADMIN_ID:
        return

    with sqlite3.connect(DB) as con:
        con.execute(
            "INSERT OR IGNORE INTO users VALUES (?, 3)",
            (uid,)
        )


def balance(uid):
    if uid == ADMIN_ID:
        return "∞"

    ensure_user(uid)

    with sqlite3.connect(DB) as con:
        row = con.execute(
            "SELECT credits FROM users WHERE user_id = ?",
            (uid,)
        ).fetchone()

    return row[0]


def charge(uid):
    if uid == ADMIN_ID:
        return True

    with sqlite3.connect(DB, timeout=15) as con:
        con.execute("BEGIN IMMEDIATE")

        con.execute(
            "INSERT OR IGNORE INTO users VALUES (?, 3)",
            (uid,)
        )

        row = con.execute(
            "SELECT credits FROM users WHERE user_id = ?",
            (uid,)
        ).fetchone()

        if row[0] < 1:
            con.rollback()
            return False

        con.execute(
            "UPDATE users SET credits = credits - 1 WHERE user_id = ?",
            (uid,)
        )

        con.commit()
        return True


def refund(uid):
    if uid == ADMIN_ID:
        return

    with sqlite3.connect(DB) as con:
        con.execute(
            "UPDATE users SET credits = credits + 1 WHERE user_id = ?",
            (uid,)
        )


def transfer(sender, recipient, amount):
    if amount <= 0 or sender == recipient or recipient == ADMIN_ID:
        return False

    with sqlite3.connect(DB, timeout=15) as con:
        con.execute("BEGIN IMMEDIATE")

        con.execute(
            "INSERT OR IGNORE INTO users VALUES (?, 3)",
            (recipient,)
        )

        if sender != ADMIN_ID:
            con.execute(
                "INSERT OR IGNORE INTO users VALUES (?, 3)",
                (sender,)
            )

            row = con.execute(
                "SELECT credits FROM users WHERE user_id = ?",
                (sender,)
            ).fetchone()

            if row[0] < amount:
                con.rollback()
                return False

            con.execute(
                "UPDATE users SET credits = credits - ? WHERE user_id = ?",
                (amount, sender)
            )

        con.execute(
            "UPDATE users SET credits = credits + ? WHERE user_id = ?",
            (amount, recipient)
        )

        con.commit()
        return True


# ---------------- СТАРТ И БАЛАНС ----------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    ensure_user(uid)

    await update.message.reply_text(
        "Привет! 👋 Я Sticker Maker!\n\n"
        "📸 Отправь фото — сделаю стикер.\n"
        "🎬 Отправь видео — сделаю анимированный стикер.\n\n"
        "⭐ 1 токен = 1 создание.\n\n"
        "Команды:\n"
        "/balance — баланс\n"
        "/buy — купить токены\n"
        "/transfer ID количество — передать токены\n"
        "/newpack — начать набор\n"
        "/createpack Название — создать набор\n"
        "/cancelpack — отменить набор"
    )


async def balance_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id

    await update.message.reply_text(
        f"⭐ Твой баланс: {balance(uid)} токенов"
    )


# ---------------- ПЕРЕДАЧА ТОКЕНОВ ----------------

async def transfer_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id

    if len(context.args) != 2:
        await update.message.reply_text(
            "Пример:\n/transfer 123456789 5"
        )
        return

    try:
        recipient = int(context.args[0])
        amount = int(context.args[1])
    except ValueError:
        await update.message.reply_text("ID и количество должны быть числами.")
        return

    if amount <= 0 or amount > 100000:
        await update.message.reply_text("Некорректное количество.")
        return

    if not transfer(uid, recipient, amount):
        await update.message.reply_text(
            "Недостаточно токенов или неверный перевод."
        )
        return

    await update.message.reply_text(
        f"✅ Успешно передано {amount} токенов!"
    )


# ---------------- ПОКУПКА ТОКЕНОВ ----------------

async def send_invoice(update, context, tokens):
    if tokens < 1 or tokens > 5000:
        await update.message.reply_text(
            "За один платёж можно купить от 1 до 5000 токенов."
        )
        return

    uid = update.effective_user.id
    stars = tokens * 2
    payload = uuid.uuid4().hex

    with sqlite3.connect(DB) as con:
        con.execute(
            "INSERT INTO pending_payments VALUES (?, ?, ?, ?)",
            (payload, uid, tokens, stars)
        )

    try:
        await context.bot.send_invoice(
            chat_id=update.effective_chat.id,
            title=f"{tokens} токенов",
            description=f"Покупка {tokens} токенов Sticker Maker",
            payload=payload,
            provider_token="",
            currency="XTR",
            prices=[
                LabeledPrice(
                    label=f"{tokens} токенов",
                    amount=stars
                )
            ]
        )

    except Exception:
        logger.exception("Invoice error")

        with sqlite3.connect(DB) as con:
            con.execute(
                "DELETE FROM pending_payments WHERE payload = ?",
                (payload,)
            )

        await update.message.reply_text(
            "Не удалось выставить счёт. Попробуй позже."
        )


async def buy_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.args:
        try:
            tokens = int(context.args[0])
        except ValueError:
            await update.message.reply_text("Укажи количество числом.")
            return

        await send_invoice(update, context, tokens)
        return

    context.user_data["awaiting_tokens"] = True

    await update.message.reply_text(
        "⭐ Покупка токенов\n\n"
        "1 токен = 2 Telegram Stars.\n\n"
        "Напиши, сколько токенов хочешь купить.\n"
        "Например: 25"
    )


async def token_amount_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.user_data.get("awaiting_tokens"):
        return

    context.user_data["awaiting_tokens"] = False

    try:
        tokens = int(update.message.text.strip())
    except ValueError:
        await update.message.reply_text("Введи количество целым числом.")
        return

    await send_invoice(update, context, tokens)


async def precheckout_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.pre_checkout_query

    with sqlite3.connect(DB) as con:
        row = con.execute(
            """SELECT user_id, tokens, stars
               FROM pending_payments WHERE payload = ?""",
            (query.invoice_payload,)
        ).fetchone()

    valid = (
        row is not None
        and row[0] == query.from_user.id
        and row[2] == query.total_amount
        and query.currency == "XTR"
    )

    if valid:
        await query.answer(ok=True)
    else:
        await query.answer(
            ok=False,
            error_message="Счёт недействителен. Создай новый через /buy."
        )


async def successful_payment_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    payment = update.message.successful_payment
    uid = update.effective_user.id

    with sqlite3.connect(DB, timeout=15) as con:
        con.execute("BEGIN IMMEDIATE")

        row = con.execute(
            """SELECT user_id, tokens, stars
               FROM pending_payments WHERE payload = ?""",
            (payment.invoice_payload,)
        ).fetchone()

        if (
            row is None
            or row[0] != uid
            or row[2] != payment.total_amount
            or payment.currency != "XTR"
        ):
            con.rollback()
            await update.message.reply_text(
                "Не удалось проверить платёж. Обратись к администратору."
            )
            return

        result = con.execute(
            """INSERT OR IGNORE INTO payments
               VALUES (?, ?, ?, ?, ?)""",
            (
                payment.telegram_payment_charge_id,
                payment.invoice_payload,
                uid,
                row[1],
                row[2]
            )
        )

        if result.rowcount == 1:
            con.execute(
                "INSERT OR IGNORE INTO users VALUES (?, 3)",
                (uid,)
            )

            con.execute(
                "UPDATE users SET credits = credits + ? WHERE user_id = ?",
                (row[1], uid)
            )

        con.execute(
            "DELETE FROM pending_payments WHERE payload = ?",
            (payment.invoice_payload,)
        )

        con.commit()

    await update.message.reply_text(
        f"🎉 Оплата прошла успешно!\n\n"
        f"Зачислено: {row[1]} токенов.\n"
        f"Баланс: {balance(uid)}"
    )


# ---------------- СОЗДАНИЕ НАБОРОВ ----------------

async def newpack(update: Update, context: ContextTypes.DEFAULT_TYPE):
    old_files = context.user_data.get("pack_files", [])

    for path, fmt in old_files:
        Path(path).unlink(missing_ok=True)

    context.user_data["pack_files"] = []

    await update.message.reply_text(
        "📦 Начинаем собирать набор!\n"
        "Отправляй фотографии или видео."
    )


async def cancelpack(update: Update, context: ContextTypes.DEFAULT_TYPE):
    files = context.user_data.pop("pack_files", [])

    for path, fmt in files:
        Path(path).unlink(missing_ok=True)

    await update.message.reply_text("Сбор набора отменён.")


async def createpack(update: Update, context: ContextTypes.DEFAULT_TYPE):
    files = context.user_data.get("pack_files", [])

    if not files:
        await update.message.reply_text(
            "Сначала отправь стикеры после /newpack."
        )
        return

    if not context.args:
        await update.message.reply_text(
            "Пример:\n/createpack Мои мемы"
        )
        return

    if len(files) > 50:
        await update.message.reply_text(
            "В наборе может быть не более 50 стикеров."
        )
        return

    formats = {fmt for path, fmt in files}

    if len(formats) > 1:
        await update.message.reply_text(
            "Нельзя смешивать фото и видео в одном наборе. "
            "Создай отдельный набор для каждого типа."
        )
        return

    title = " ".join(context.args)

    if len(title) > 64:
        await update.message.reply_text(
            "Название должно быть не длиннее 64 символов."
        )
        return

    bot_username = (await context.bot.get_me()).username
    name = f"p{update.effective_user.id}{int(time.time())}_by_{bot_username}"

    opened = []

    try:
        stickers = []

        for path, fmt in files:
            f = open(path, "rb")
            opened.append(f)

            stickers.append(
                InputSticker(
                    sticker=InputFile(f),
                    format=fmt,
                    emoji_list=["🙂"]
                )
            )

        await context.bot.create_new_sticker_set(
            user_id=update.effective_user.id,
            name=name,
            title=title,
            stickers=stickers
        )

        await update.message.reply_text(
            "🎉 Набор создан!\n\n"
            f"https://t.me/addstickers/{name}"
        )

        context.user_data.pop("pack_files", None)

        for path, fmt in files:
            Path(path).unlink(missing_ok=True)

    except Exception:
        logger.exception("Sticker set error")
        await update.message.reply_text(
            "Не получилось создать набор. Проверь ограничения Telegram."
        )

    finally:
        for f in opened:
            f.close()


# ---------------- ФОТО ----------------

async def photo_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    uid = update.effective_user.id

    if uid != ADMIN_ID and balance(uid) < 1:
        await message.reply_text(
            "😔 Токены закончились!\nИспользуй /buy для покупки."
        )
        return

    folder = UPLOADS / str(uid)
    folder.mkdir(exist_ok=True)

    filename = folder / f"{uuid.uuid4().hex}.webp"
    keep_file = False

    try:
        tg_file = await message.photo[-1].get_file()
        await tg_file.download_to_drive(filename)

        with Image.open(filename) as original:
            img = original.convert("RGBA")
            img.thumbnail((512, 512))

            canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
            canvas.alpha_composite(
                img,
                ((512 - img.width) // 2, (512 - img.height) // 2)
            )
            canvas.save(filename, "WEBP", quality=90)

        if filename.stat().st_size > 512 * 1024:
            await message.reply_text("Фото слишком большое для стикера.")
            return

        if not charge(uid):
            await message.reply_text("Токены закончились!")
            return

        try:
            with open(filename, "rb") as f:
                await message.reply_sticker(sticker=f)
        except Exception:
            refund(uid)
            raise

        files = context.user_data.get("pack_files")

        if files is not None and len(files) < 50:
            files.append((str(filename), "static"))
            keep_file = True
            await message.reply_text(
                f"Добавлено в набор! Всего: {len(files)}"
            )

    except Exception:
        logger.exception("Photo error")
        await message.reply_text("Не получилось создать стикер.")

    finally:
        if not keep_file:
            filename.unlink(missing_ok=True)


# ---------------- ВИДЕО ----------------

async def video_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    uid = update.effective_user.id

    if uid != ADMIN_ID and balance(uid) < 1:
        await message.reply_text(
            "😔 Токены закончились!\nИспользуй /buy для покупки."
        )
        return

    folder = UPLOADS / str(uid)
    folder.mkdir(exist_ok=True)

    source = folder / f"{uuid.uuid4().hex}.mp4"
    output = source.with_suffix(".webm")
    keep_file = False

    try:
        tg_file = await message.video.get_file()
        await tg_file.download_to_drive(source)

        command = [
            "ffmpeg", "-y", "-i", str(source),
            "-t", "3",
            "-vf",
            "fps=25,scale=512:512:force_original_aspect_ratio=decrease,pad=512:512:(ow-iw)/2:(oh-ih)/2",
            "-an", "-c:v", "libvpx-vp9",
            "-b:v", "0", "-crf", "50",
            "-deadline", "good", "-cpu-used", "5",
            "-f", "webm", str(output)
        ]

        result = subprocess.run(
            command,
            capture_output=True,
            timeout=120
        )

        if result.returncode != 0 or not output.exists():
            await message.reply_text("Не удалось обработать видео.")
            return

        if output.stat().st_size > 256 * 1024:
            await message.reply_text(
                "Видео слишком большое для стикера. "
                "Попробуй короткий фрагмент."
            )
            return

        if not charge(uid):
            await message.reply_text("Токены закончились!")
            return

        try:
            with open(output, "rb") as f:
                await message.reply_sticker(sticker=f)
        except Exception:
            refund(uid)
            raise

        files = context.user_data.get("pack_files")

        if files is not None and len(files) < 50:
            files.append((str(output), "video"))
            keep_file = True
            await message.reply_text(
                f"Видео добавлено в набор! Всего: {len(files)}"
            )

    except subprocess.TimeoutExpired:
        await message.reply_text("Обработка видео заняла слишком много времени.")
    except Exception:
        logger.exception("Video error")
        await message.reply_text("Не получилось создать стикер.")

    finally:
        source.unlink(missing_ok=True)

        if not keep_file:
            output.unlink(missing_ok=True)


# ---------------- ЗАПУСК ----------------

def main():
    if not TOKEN:
        raise RuntimeError("Не найден BOT_TOKEN в .env")

    init_db()

    app = Application.builder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("balance", balance_cmd))
    app.add_handler(CommandHandler("transfer", transfer_cmd))
    app.add_handler(CommandHandler("buy", buy_cmd))

    app.add_handler(CommandHandler("newpack", newpack))
    app.add_handler(CommandHandler("cancelpack", cancelpack))
    app.add_handler(CommandHandler("createpack", createpack))

    app.add_handler(
        PreCheckoutQueryHandler(precheckout_callback)
    )

    app.add_handler(
        MessageHandler(
            filters.SUCCESSFUL_PAYMENT,
            successful_payment_handler
        )
    )

    app.add_handler(MessageHandler(filters.PHOTO, photo_handler))
    app.add_handler(MessageHandler(filters.VIDEO, video_handler))

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            token_amount_handler
        )
    )

    print("Sticker Maker запущен!")
    app.run_polling()


if __name__ == "__main__":
    main()
