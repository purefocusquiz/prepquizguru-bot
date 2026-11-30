
import os
import asyncio
import hmac
from contextlib import asynccontextmanager

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from fastapi import FastAPI, Request, HTTPException
from telegram import (
    Update,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    WebAppInfo,
    ReplyKeyboardRemove,
)
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
)



BOT_TOKEN = os.getenv("BOT_TOKEN")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET")
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL")

ANALYTICS_API_URL = os.getenv(
    "ANALYTICS_API_URL",
    "https://prepquizguru-api.onrender.com"
)
ANALYTICS_INTERNAL_SECRET = os.getenv("ANALYTICS_INTERNAL_SECRET")
SCHEDULER_SECRET = os.getenv("SCHEDULER_SECRET", "").strip()
bot_application = None

# --------------------------------------------------
# INTERACTIVE DAILY QUIZ
# --------------------------------------------------

async def fetch_daily_quiz():
    if not ANALYTICS_INTERNAL_SECRET:
        print("Daily quiz failed: internal secret is missing.")
        return None

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.get(
                f"{ANALYTICS_API_URL.rstrip('/')}/internal/daily-quiz",
                headers={
                    "X-Analytics-Secret": ANALYTICS_INTERNAL_SECRET
                }
            )

            response.raise_for_status()
            return response.json()

    except Exception as exc:
        print(
            "Daily quiz fetch failed:",
            type(exc).__name__
        )
        return None


async def claim_daily_quiz_deliveries(batch_size: int = 50):
    if not ANALYTICS_INTERNAL_SECRET:
        print("Delivery claim failed: internal secret is missing.")
        return None

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                f"{ANALYTICS_API_URL.rstrip('/')}/internal/daily-quiz/deliveries/claim",
                headers={
                    "X-Analytics-Secret": ANALYTICS_INTERNAL_SECRET
                },
                params={
                    "batch_size": batch_size
                }
            )

            response.raise_for_status()
            return response.json()

    except Exception as exc:
        print(
            "Daily quiz delivery claim failed:",
            type(exc).__name__
        )
        return None


async def mark_daily_quiz_delivery_sent(
    delivery_key: str,
    telegram_id: int
):
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post(
            f"{ANALYTICS_API_URL.rstrip('/')}/internal/notification-deliveries/{delivery_key}/{telegram_id}/sent",
            headers={
                "X-Analytics-Secret": ANALYTICS_INTERNAL_SECRET
            }
        )
        response.raise_for_status()
        return response.json()


async def mark_daily_quiz_delivery_failed(
    delivery_key: str,
    telegram_id: int,
    error_message: str
):
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post(
            f"{ANALYTICS_API_URL.rstrip('/')}/internal/notification-deliveries/{delivery_key}/{telegram_id}/failed",
            headers={
                "X-Analytics-Secret": ANALYTICS_INTERNAL_SECRET
            },
            params={
                "error_message": error_message[:500]
            }
        )
        response.raise_for_status()
        return response.json()

# --------------------------------------------------
# RECOVER STUCK NOTIFICATION DELIVERIES
# --------------------------------------------------

async def recover_stuck_daily_quiz_deliveries():
    url = (
        f"{ANALYTICS_API_URL}/internal/"
        "notification-deliveries/recover"
    )

    headers = {
        "X-Analytics-Secret": ANALYTICS_INTERNAL_SECRET
    }

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                url,
                headers=headers
            )

            response.raise_for_status()

            result = response.json()

            recovered_count = result.get("recovered_count", 0)

            print(
                f"Recovered {recovered_count} stuck notification deliveries."
            )

            return recovered_count

    except Exception as exc:
        print(
            "Notification recovery failed:",
            type(exc).__name__
        )

        return None


# --------------------------------------------------
# DAILY QUIZ DELIVERY WORKER
# --------------------------------------------------


async def run_daily_quiz_delivery():
    print("Starting daily quiz delivery...")

    quiz = await fetch_daily_quiz()

    if not quiz:
        raise RuntimeError(
            "Daily quiz unavailable. Delivery cannot continue."
        )

    delivery_key = f"daily_quiz:{quiz['quiz_date']}"

    total_sent = 0
    total_failed = 0

    while True:
        batch = await claim_daily_quiz_deliveries(batch_size=50)

        # None means the API request failed.
        if batch is None:
            raise RuntimeError(
                "Could not claim notification deliveries from API."
            )

        if not isinstance(batch, dict):
            raise RuntimeError(
                "Invalid delivery batch response from API."
            )

        telegram_ids = batch.get("telegram_ids")

        if not isinstance(telegram_ids, list):
            raise RuntimeError(
                "Invalid telegram_ids in delivery batch."
            )

        # An empty list means there are no more eligible users.
        if not telegram_ids:
            break

        print(
            f"Processing batch of {len(telegram_ids)} recipients."
        )

        for telegram_id in telegram_ids:
            sent = False

            try:
                sent = await send_daily_quiz(
                    chat_id=telegram_id,
                    quiz=quiz
                )

                if sent:
                    await mark_daily_quiz_delivery_sent(
                        delivery_key,
                        telegram_id
                    )
                    total_sent += 1

                else:
                    await mark_daily_quiz_delivery_failed(
                        delivery_key,
                        telegram_id,
                        "Telegram message sending failed"
                    )
                    total_failed += 1

            except Exception as exc:
                print(
                    f"Delivery processing failed for user {telegram_id}:",
                    type(exc).__name__
                )

                # If Telegram sending failed, record the failure.
                # If sending succeeded but status reporting failed,
                # leave it for stuck-delivery recovery.
                if not sent:
                    try:
                        await mark_daily_quiz_delivery_failed(
                            delivery_key,
                            telegram_id,
                            type(exc).__name__
                        )
                        total_failed += 1

                    except Exception:
                        print(
                            f"Could not update failed delivery "
                            f"for user {telegram_id}."
                        )

            await asyncio.sleep(0.05)

    print(
        f"Daily quiz delivery finished. "
        f"Sent: {total_sent}, Failed: {total_failed}"
    )

    return {
        "status": "completed",
        "sent": total_sent,
        "failed": total_failed
    }


# --------------------------------------------------
# DAILY QUIZ DELIVERY WITH RETRIES
# --------------------------------------------------

async def run_daily_quiz_delivery_with_retries():
    print("Starting daily quiz delivery cycle.")

    # First delivery pass
    await recover_stuck_daily_quiz_deliveries()
    await run_daily_quiz_delivery()

    # Second pass: wait at least 5 minutes
    print("Waiting 5 minutes before the second delivery pass.")
    await asyncio.sleep(5 * 60)

    await recover_stuck_daily_quiz_deliveries()
    await run_daily_quiz_delivery()

    # Third pass: wait at least 30 minutes
    print("Waiting 30 minutes before the final delivery pass.")
    await asyncio.sleep(30 * 60)

    await recover_stuck_daily_quiz_deliveries()
    await run_daily_quiz_delivery()

    print("Daily quiz delivery cycle completed.")

# --------------------------------------------------
# TUESDAY / THURSDAY / SATURDAY QUIZ SCHEDULER
# --------------------------------------------------

IST = ZoneInfo("Asia/Kolkata")


async def scheduled_daily_quiz_loop():
    while True:
        now = datetime.now(IST)

        next_run = now.replace(
            hour=19,
            minute=0,
            second=0,
            microsecond=0
        )

        # Tuesday = 1, Thursday = 3, Saturday = 5
        while (
            next_run.weekday() not in (1, 3, 5)
            or next_run <= now
        ):
            next_run += timedelta(days=1)
            next_run = next_run.replace(
                hour=19,
                minute=0,
                second=0,
                microsecond=0
            )

        wait_seconds = (next_run - now).total_seconds()

        print(
            f"Next quiz notification scheduled for "
            f"{next_run.strftime('%A, %d %B %Y at %I:%M %p IST')}."
        )

        await asyncio.sleep(wait_seconds)

        try:
            await run_daily_quiz_delivery_with_retries()

        except Exception as exc:
            print(
                "Scheduled quiz delivery failed:",
                type(exc).__name__
            )


async def send_daily_quiz(chat_id: int, quiz: dict):
    if not quiz:
        return False

    quiz_date = quiz["quiz_date"]
    question_id = quiz["question_id"]
    category = quiz["category"]

    question_text = (
        f"🎯 PREPQUIZGURU DAILY CHALLENGE\n\n"
        f"📚 {category}\n\n"
        f"{quiz['question']}\n\n"
    )

    keyboard = []

    options = quiz["options"]


    for option in ("A", "B", "C", "D"):
        option_text = options[option]


        button_text = f"{option}. {option_text}"

        # Telegram inline button text has a length limit.
        if len(button_text) > 60:
            button_text = button_text[:57] + "..."

        keyboard.append(
            InlineKeyboardButton(
                button_text,
                callback_data=(
                    f"dq|{quiz_date}|{question_id}|{option}"
                )
            )
        )


    reply_markup = InlineKeyboardMarkup([
        keyboard[:2],
        keyboard[2:]
    ])

    try:

        await bot_application.bot.send_message(
            chat_id=chat_id,
            text=question_text,
            reply_markup=reply_markup
        )

        return True

    except Exception as exc:
        print(
            "Daily quiz delivery failed:",
            type(exc).__name__
        )
        return False


# --------------------------------------------------
# HANDLE DAILY QUIZ ANSWERS
# --------------------------------------------------

async def handle_daily_quiz_answer(
    update: Update,
    context
):
    query = update.callback_query

    if not query:
        return


    try:
        parts = query.data.split("|")

        if len(parts) != 4 or parts[0] != "dq":
            await query.answer(
                "Invalid quiz button.",
                show_alert=True
            )
            return

        _, quiz_date, question_id_text, selected_option = parts

        question_id = int(question_id_text)
        
        if question_id <= 0:
            raise ValueError("Invalid question ID")
        
        if selected_option not in ("A", "B", "C", "D"):
            raise ValueError("Invalid option")
        await query.answer()
        
    except (ValueError, AttributeError):
        await query.answer(
            "Invalid quiz selection.",
            show_alert=True
        )
        return

    if not ANALYTICS_INTERNAL_SECRET:
        await query.message.reply_text(
            "Unable to submit your answer right now. Please try again later."
        )
        return

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                f"{ANALYTICS_API_URL.rstrip('/')}/internal/daily-quiz/answer",
                headers={
                    "X-Analytics-Secret": ANALYTICS_INTERNAL_SECRET
                },
                json={
                    "telegram_id": query.from_user.id,
                    "quiz_date": quiz_date,
                    "question_id": question_id,
                    "selected_option": selected_option,
                }
            )

            response.raise_for_status()
            result = response.json()

    except httpx.HTTPStatusError as exc:
        print(
            "Daily quiz answer rejected:",
            exc.response.status_code
        )

        await query.message.reply_text(
            "Unable to record your answer. Please try again later."
        )
        return

    except Exception as exc:
        print(
            "Daily quiz answer submission failed:",
            type(exc).__name__
        )

        await query.message.reply_text(
            "Something went wrong while submitting your answer."
        )
        return

    correct_option = result["correct_option"]
    saved_option = result["selected_option"]
    is_correct = result["is_correct"]

    if result["already_answered"]:
        heading = (
            "ℹ️ You have already answered this challenge.\n"
            f"Your recorded answer: {saved_option}"
        )
    elif is_correct:
        heading = "🎉 Correct answer!"
    else:
        heading = "❌ Incorrect answer!"

    explanation = result.get("explanation") or ""
    explanation_ta = result.get("explanation_ta") or ""

    result_text = (
        f"{heading}\n\n"
        f"Your answer: {saved_option}\n"
        f"Correct answer: {correct_option}\n\n"
        f"📖 Explanation:\n{explanation}"
    )

    if explanation_ta:
        result_text += f"\n\n📖 விளக்கம்:\n{explanation_ta}"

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

    try:
        await query.edit_message_text(
            text=result_text,
            reply_markup=keyboard
        )

    except Exception as exc:
        print(
            "Daily quiz result display failed:",
            type(exc).__name__
        )



async def track_bot_start(user):
    if not user or not ANALYTICS_INTERNAL_SECRET:
        return

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(
                f"{ANALYTICS_API_URL.rstrip('/')}/internal/bot-start",
                headers={
                    "X-Analytics-Secret": ANALYTICS_INTERNAL_SECRET
                },
                json={
                    "telegram_id": user.id,
                    "username": user.username,
                    "first_name": user.first_name,
                },
            )
            response.raise_for_status()

    except Exception as exc:
        print(
            "Bot-start analytics tracking failed:",
            type(exc).__name__
        )


async def start(update: Update, context):
    context.user_data.clear()

    # Record the Telegram user without delaying the welcome messages.
    asyncio.create_task(
        track_bot_start(update.effective_user)
    )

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
        "Practice General Tamil, General English, Aptitude, "
        "Reasoning and General Studies.\n\n"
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
    global bot_application
    bot_application = telegram_app
    
    telegram_app.add_handler(CommandHandler("start", start))
    
    telegram_app.add_handler(
        CallbackQueryHandler(
            handle_daily_quiz_answer,
            pattern=r"^dq\|"
        )
    )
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

# --------------------------------------------------
# SECURE EXTERNAL DAILY QUIZ SCHEDULER
# --------------------------------------------------

@api.post("/internal/scheduler/daily-quiz")
async def trigger_daily_quiz_scheduler(request: Request):

    if not SCHEDULER_SECRET:
        raise HTTPException(
            status_code=503,
            detail="Scheduler secret is not configured."
        )

    received_secret = request.headers.get("X-Scheduler-Secret", "")

    if not hmac.compare_digest(
        received_secret,
        SCHEDULER_SECRET
    ):
        raise HTTPException(
            status_code=403,
            detail="Invalid scheduler authentication."
        )

    try:
        recovered_count = await recover_stuck_daily_quiz_deliveries()

        if recovered_count is None:
            raise RuntimeError(
                "Could not recover stuck notification deliveries."
            )

        print(
            f"Recovered {recovered_count} stuck deliveries."
        )

        await run_daily_quiz_delivery()

        return {
            "status": "ok",
            "message": "Daily quiz delivery pass completed."
        }

    except Exception as exc:
        print(
            "External scheduler delivery failed:",
            type(exc).__name__
        )

        raise HTTPException(
            status_code=500,
            detail="Daily quiz delivery failed."
        )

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

    if not received_secret or not hmac.compare_digest(
        received_secret,
        expected_secret
    ):
        raise HTTPException(status_code=403, detail="Invalid secret")

    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    telegram_app = request.app.state.telegram_app

    update = Update.de_json(data, telegram_app.bot)

    await telegram_app.process_update(update)

    return {"ok": True}
