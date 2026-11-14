
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, HTTPException
from telegram import (
    Update,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    WebAppInfo,
    ReplyKeyboardRemove,
)
from telegram.ext import Application, CommandHandler


BOT_TOKEN = os.getenv("BOT_TOKEN")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET")
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL")


async def start(update: Update, context):
    context.user_data.clear()

    await update.message.reply_text(
        "Opening PrepQuizGuru...",
        reply_markup=ReplyKeyboardRemove()
    )

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "🚀 Open PrepQuizGuru",
                web_app=WebAppInfo(
                    url="https://purefocusquiz.github.io/prepquizguru-web/"
                )
            )
        ]
    ])

    await update.message.reply_text(
        "🎯 Welcome to PrepQuizGuru!\n\n"
        "Practice General English, Aptitude, Reasoning "
        "and General Studies.\n\n"
        "Select the button below to start practising.",
        reply_markup=keyboard
    )


@asynccontextmanager
async def lifespan(api: FastAPI):
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable is missing.")

    if not WEBHOOK_SECRET:
        raise RuntimeError("WEBHOOK_SECRET environment variable is missing.")

    if not RENDER_EXTERNAL_URL:
        raise RuntimeError("RENDER_EXTERNAL_URL environment variable is missing.")

    telegram_app = (
        Application.builder()
        .token(BOT_TOKEN)
        .connect_timeout(30)
        .read_timeout(30)
        .write_timeout(30)
        .pool_timeout(30)
        .build()
    )

    telegram_app.add_handler(CommandHandler("start", start))

    await telegram_app.initialize()
    await telegram_app.start()

    webhook_url = (
        f"{RENDER_EXTERNAL_URL.rstrip('/')}/telegram-webhook"
    )

    await telegram_app.bot.set_webhook(
        url=webhook_url,
        secret_token=WEBHOOK_SECRET,
        allowed_updates=Update.ALL_TYPES
    )

    api.state.telegram_app = telegram_app

    print("PrepQuizGuruBot webhook is active.")

    try:
        yield
    finally:
        await telegram_app.stop()
        await telegram_app.shutdown()


api = FastAPI(lifespan=lifespan)


@api.get("/")
async def home():
    return {"status": "ok", "service": "PrepQuizGuru Bot"}


@api.get("/health")
async def health():
    return {"status": "ok", "service": "PrepQuizGuru Bot"}


@api.post("/telegram-webhook")
async def telegram_webhook(request: Request):
    expected_secret = WEBHOOK_SECRET
    received_secret = request.headers.get(
        "X-Telegram-Bot-Api-Secret-Token"
    )

    if received_secret != expected_secret:
        raise HTTPException(status_code=403, detail="Invalid secret")

    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    telegram_app = request.app.state.telegram_app

    update = Update.de_json(data, telegram_app.bot)

    await telegram_app.process_update(update)

    return {"ok": True}
