
import os
import asyncio
import hmac
from contextlib import asynccontextmanager


import httpx
from telegram.error import (
    BadRequest,
    Forbidden,
    ChatMigrated,
    InvalidToken,
    RetryAfter,
)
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
        f"{ANALYTICS_API_URL.rstrip('/')}/internal/"
        "notification-deliveries/recover"
    )

    headers = {
        "X-Analytics-Secret": ANALYTICS_INTERNAL_SECRET
    }

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                url,
                headers=headers,
                params={"notification_type": "daily_quiz"}
            )

            response.raise_for_status()

            result = response.json()

            recovered_count = result.get("recovered_count", 0)

            print(
                f"Recovered {recovered_count} stuck daily quiz deliveries."
            )

            return recovered_count

    except httpx.HTTPStatusError as exc:
        print(
            "Daily quiz recovery failed:",
            "HTTPStatusError",
            f"status={exc.response.status_code}",
            f"response={exc.response.text[:300]}"
        )

        return None

    except httpx.TimeoutException as exc:
        print(
            "Daily quiz recovery failed:",
            type(exc).__name__
        )

        return None

    except httpx.RequestError as exc:
        print(
            "Daily quiz recovery failed:",
            type(exc).__name__
        )

        return None

    except Exception as exc:
        print(
            "Daily quiz recovery failed:",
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

    delivery_key = None
    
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
        
        batch_delivery_key = batch.get("delivery_key")
        
        if not isinstance(batch_delivery_key, str) or not batch_delivery_key:
            raise RuntimeError(
                "Invalid delivery_key in delivery batch."
            )
        
        if delivery_key is None:
            delivery_key = batch_delivery_key
        elif delivery_key != batch_delivery_key:
            raise RuntimeError(
                "Delivery key changed between batches."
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


# --------------------------------------------------
# INACTIVITY REMINDER DELIVERY
# --------------------------------------------------

async def recover_stuck_reminder_deliveries():
    if not ANALYTICS_INTERNAL_SECRET:
        raise RuntimeError("Internal analytics secret is missing.")

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                (
                    f"{ANALYTICS_API_URL.rstrip('/')}/internal/"
                    "notification-deliveries/recover"
                ),
                headers={
                    "X-Analytics-Secret": ANALYTICS_INTERNAL_SECRET
                },
                params={
                    "notification_type": "reminder"
                }
            )

            response.raise_for_status()
            result = response.json()

            recovered_count = result.get("recovered_count", 0)

            print(
                f"Recovered {recovered_count} stuck reminder deliveries."
            )

            return recovered_count

    except Exception as exc:
        print(
            "Reminder recovery failed:",
            type(exc).__name__
        )
        raise


async def claim_inactivity_reminder_deliveries():
    if not ANALYTICS_INTERNAL_SECRET:
        raise RuntimeError("Internal analytics secret is missing.")

    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(
            (
                f"{ANALYTICS_API_URL.rstrip('/')}/internal/"
                "reminders/deliveries/claim"
            ),
            headers={
                "X-Analytics-Secret": ANALYTICS_INTERNAL_SECRET
            }
        )

        response.raise_for_status()
        result = response.json()

    if not isinstance(result, dict):
        raise RuntimeError("Invalid reminder claim response.")

    deliveries = result.get("deliveries")

    if not isinstance(deliveries, list):
        raise RuntimeError("Invalid reminder deliveries list.")

    return deliveries


async def authorize_inactivity_reminder_delivery(
    delivery_key: str,
    telegram_id: int
):
    if not ANALYTICS_INTERNAL_SECRET:
        raise RuntimeError("Internal analytics secret is missing.")

    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post(
            (
                f"{ANALYTICS_API_URL.rstrip('/')}/internal/"
                "reminders/deliveries/authorize"
            ),
            headers={
                "X-Analytics-Secret": ANALYTICS_INTERNAL_SECRET
            },
            json={
                "delivery_key": delivery_key,
                "telegram_id": telegram_id
            }
        )

        response.raise_for_status()
        result = response.json()

    if not isinstance(result, dict):
        raise RuntimeError("Invalid reminder authorization response.")

    if not isinstance(result.get("authorized"), bool):
        raise RuntimeError("Missing authorization result.")

    return result


async def mark_reminder_delivery_sent(
    delivery_key: str,
    telegram_id: int
):
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post(
            (
                f"{ANALYTICS_API_URL.rstrip('/')}/internal/"
                f"notification-deliveries/{delivery_key}/"
                f"{telegram_id}/sent"
            ),
            headers={
                "X-Analytics-Secret": ANALYTICS_INTERNAL_SECRET
            }
        )

        response.raise_for_status()
        return response.json()


async def mark_reminder_delivery_failed(
    delivery_key: str,
    telegram_id: int,
    error_message: str
):
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post(
            (
                f"{ANALYTICS_API_URL.rstrip('/')}/internal/"
                f"notification-deliveries/{delivery_key}/"
                f"{telegram_id}/failed"
            ),
            headers={
                "X-Analytics-Secret": ANALYTICS_INTERNAL_SECRET
            },
            params={
                "error_message": error_message[:500]
            }
        )

        response.raise_for_status()
        return response.json()


async def mark_reminder_delivery_uncertain(
    delivery_key: str,
    telegram_id: int,
    error_message: str
):
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post(
            (
                f"{ANALYTICS_API_URL.rstrip('/')}/internal/"
                f"notification-deliveries/{delivery_key}/"
                f"{telegram_id}/uncertain"
            ),
            headers={
                "X-Analytics-Secret": ANALYTICS_INTERNAL_SECRET
            },
            params={
                "error_message": error_message[:500]
            }
        )

        response.raise_for_status()
        return response.json()


async def send_inactivity_reminder(telegram_id: int):
    if not bot_application:
        raise RuntimeError("Telegram bot application is not ready.")

    await bot_application.bot.send_message(
        chat_id=telegram_id,
        text=(
            "👋 It's been a while since your last visit to PrepQuizGuru!\n\n"
            "📚 Your competitive exam preparation doesn't have to stop.\n\n"
            "Take a few minutes today to practise General Tamil, "
            "General English, Aptitude, Reasoning or General Studies.\n\n"
            "🚀 Open PrepQuizGuru and continue your preparation."
        ),
        reply_markup=InlineKeyboardMarkup([
            [
                InlineKeyboardButton(
                    "🚀 Resume Practice",
                    web_app=WebAppInfo(
                        url=(
                            "https://purefocusquiz.github.io/"
                            "prepquizguru-web/"
                        )
                    )
                )
            ]
        ])
    )



async def run_inactivity_reminder_delivery():
    print("Starting inactivity reminder delivery...")

    recovered_count = await recover_stuck_reminder_deliveries()

    print(
        f"Stuck reminder deliveries recovered: {recovered_count}"
    )

    total_sent = 0
    total_failed = 0
    total_uncertain = 0
    total_skipped = 0

    # These exceptions represent explicit Telegram API rejections.
    definite_telegram_failures = (
        BadRequest,
        Forbidden,
        ChatMigrated,
        InvalidToken,
        RetryAfter,
    )

    while True:
        deliveries = await claim_inactivity_reminder_deliveries()

        if not deliveries:
            break

        print(
            f"Processing {len(deliveries)} inactivity reminders."
        )

        for delivery in deliveries:
            if not isinstance(delivery, dict):
                print("Skipping invalid reminder delivery record.")
                total_skipped += 1
                continue

            delivery_key = delivery.get("delivery_key")
            telegram_id = delivery.get("telegram_id")

            if (
                not isinstance(delivery_key, str)
                or not delivery_key
                or not isinstance(telegram_id, int)
                or isinstance(telegram_id, bool)
                or telegram_id <= 0
            ):
                print("Skipping reminder with invalid delivery details.")
                total_skipped += 1
                continue

            # Recheck eligibility immediately before sending.
            try:
                authorization = (
                    await authorize_inactivity_reminder_delivery(
                        delivery_key,
                        telegram_id
                    )
                )

                if (
                    not isinstance(authorization, dict)
                    or not isinstance(
                        authorization.get("authorized"),
                        bool
                    )
                ):
                    raise ValueError(
                        "Invalid authorization response"
                    )

            except Exception as exc:
                print(
                    f"Reminder authorization failed for user "
                    f"{telegram_id}: {type(exc).__name__}"
                )

                # Leave it in sending status.
                # Recovery will mark it uncertain after 10 minutes.
                total_skipped += 1
                await asyncio.sleep(0.05)
                continue

            if not authorization["authorized"]:
                print(
                    f"Reminder skipped for user {telegram_id}: "
                    f"{authorization.get('reason', 'not authorized')}"
                )

                total_skipped += 1
                await asyncio.sleep(0.05)
                continue

            # Send only after successful authorization.
            try:
                await send_inactivity_reminder(telegram_id)

            except definite_telegram_failures as exc:
                print(
                    f"Telegram explicitly rejected reminder for user "
                    f"{telegram_id}: {type(exc).__name__}"
                )

                try:
                    await mark_reminder_delivery_failed(
                        delivery_key,
                        telegram_id,
                        type(exc).__name__
                    )

                    total_failed += 1

                except Exception as status_exc:
                    print(
                        f"Could not record failed reminder for user "
                        f"{telegram_id}: {type(status_exc).__name__}"
                    )

                    # Leave sending. Recovery will mark it uncertain.

                await asyncio.sleep(0.05)
                continue

            except Exception as exc:
                # Timeout, network failure, server error, or unknown
                # exception: Telegram may already have accepted the message.
                print(
                    f"Reminder outcome uncertain for user "
                    f"{telegram_id}: {type(exc).__name__}"
                )

                try:
                    await mark_reminder_delivery_uncertain(
                        delivery_key,
                        telegram_id,
                        type(exc).__name__
                    )

                    total_uncertain += 1

                except Exception as status_exc:
                    print(
                        f"Could not record uncertain reminder for user "
                        f"{telegram_id}: {type(status_exc).__name__}"
                    )

                    # Leave sending. Recovery will mark it uncertain.

                await asyncio.sleep(0.05)
                continue

            # Telegram accepted the message.
            try:
                await mark_reminder_delivery_sent(
                    delivery_key,
                    telegram_id
                )

                total_sent += 1

            except Exception as exc:
                print(
                    f"Could not record sent reminder for user "
                    f"{telegram_id}: {type(exc).__name__}"
                )

                # Leave sending. Recovery will mark it uncertain.

            await asyncio.sleep(0.05)

    print(
        "Inactivity reminder delivery finished. "
        f"Sent: {total_sent}, "
        f"Failed: {total_failed}, "
        f"Uncertain: {total_uncertain}, "
        f"Skipped: {total_skipped}"
    )

    return {
        "status": "completed",
        "sent": total_sent,
        "failed": total_failed,
        "uncertain": total_uncertain,
        "skipped": total_skipped
    }



# --------------------------------------------------
# NOTIFICATION SETTINGS
# --------------------------------------------------

async def fetch_notification_preferences(telegram_id: int):
    if not ANALYTICS_INTERNAL_SECRET:
        raise RuntimeError("Internal analytics secret is missing.")

    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.get(
            (
                f"{ANALYTICS_API_URL.rstrip('/')}/internal/"
                f"notification-preferences/{telegram_id}"
            ),
            headers={
                "X-Analytics-Secret": ANALYTICS_INTERNAL_SECRET
            }
        )

        response.raise_for_status()
        result = response.json()

    if (
        not isinstance(result.get("daily_quiz_enabled"), bool)
        or not isinstance(result.get("reminders_enabled"), bool)
    ):
        raise RuntimeError("Invalid notification preferences response.")

    return result


async def save_notification_preference(
    telegram_id: int,
    preference: str,
    enabled: bool
):
    if not ANALYTICS_INTERNAL_SECRET:
        raise RuntimeError("Internal analytics secret is missing.")
        
    allowed_preferences = {
        "daily_quiz_enabled",
        "reminders_enabled",
    }

    if preference not in allowed_preferences:
        raise ValueError("Invalid notification preference.")

    if not isinstance(enabled, bool):
        raise ValueError("Invalid preference value.")

    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.put(
            (
                f"{ANALYTICS_API_URL.rstrip('/')}/internal/"
                "notification-preferences"
            ),
            headers={
                "X-Analytics-Secret": ANALYTICS_INTERNAL_SECRET
            },
            json={
                "telegram_id": telegram_id,
                preference: enabled,
            }
        )

        response.raise_for_status()
        result = response.json()

    return result


def build_settings_keyboard(preferences: dict):
    daily_status = (
        "ON" if preferences["daily_quiz_enabled"] else "OFF"
    )

    reminder_status = (
        "ON" if preferences["reminders_enabled"] else "OFF"
    )

    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                f"Daily Quiz: {daily_status}",
                callback_data="settings|daily_quiz_enabled"
            )
        ],
        [
            InlineKeyboardButton(
                f"Inactivity Reminders: {reminder_status}",
                callback_data="settings|reminders_enabled"
            )
        ]
    ])


def build_settings_text(preferences: dict):
    daily_status = (
        "ON" if preferences["daily_quiz_enabled"] else "OFF"
    )

    reminder_status = (
        "ON" if preferences["reminders_enabled"] else "OFF"
    )

    return (
        "⚙️ NOTIFICATION SETTINGS\n\n"
        f"🎯 Daily Quiz: {daily_status}\n"
        f"🔔 Inactivity Reminders: {reminder_status}\n\n"
        "Tap a setting below to switch it ON or OFF."
    )


async def settings(update: Update, context):
    if update.effective_chat.type != "private":
        await update.effective_message.reply_text(
            "Please manage notification settings in a private chat."
        )
        return

    telegram_id = update.effective_user.id

    try:
        preferences = await fetch_notification_preferences(
            telegram_id
        )

        await update.effective_message.reply_text(
            build_settings_text(preferences),
            reply_markup=build_settings_keyboard(preferences)
        )

    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code

        print(
            "Settings retrieval failed:",
            f"status={status_code}"
        )

        if status_code == 404:
            message = (
                "I couldn't find your notification settings. "
                "Please send /start first and try /settings again."
            )
        else:
            message = (
                "Unable to load your settings right now. "
                "Please try again later."
            )

        await update.effective_message.reply_text(message)

    except Exception as exc:
        print(
            "Settings retrieval failed:",
            type(exc).__name__
        )

        await update.effective_message.reply_text(
            "Unable to load your settings right now. "
            "Please try again later."
        )


async def handle_settings_callback(
    update: Update,
    context
):
    query = update.callback_query

    if (
        not query.message
        or query.message.chat.type != "private"
    ):
        await query.answer(
            "Please manage settings in a private chat.",
            show_alert=True
        )
        return

    parts = (query.data or "").split("|")

    if len(parts) != 2:
        await query.answer(
            "Invalid settings request.",
            show_alert=True
        )
        return

    preference = parts[1]

    if preference not in {
        "daily_quiz_enabled",
        "reminders_enabled",
    }:
        await query.answer(
            "Invalid setting.",
            show_alert=True
        )
        return

    telegram_id = query.from_user.id

    try:
        current = await fetch_notification_preferences(
            telegram_id
        )

        new_value = not current[preference]

        updated = await save_notification_preference(
            telegram_id,
            preference,
            new_value
        )

        await query.edit_message_text(
            build_settings_text(updated),
            reply_markup=build_settings_keyboard(updated)
        )

        await query.answer("Setting updated.")

    except Exception as exc:
        print(
            "Settings update failed:",
            type(exc).__name__
        )

        await query.answer(
            "Unable to update this setting. Please try again.",
            show_alert=True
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


async def claim_campaign_deliveries():
    if not ANALYTICS_INTERNAL_SECRET:
        raise RuntimeError("Internal analytics secret is missing.")

    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(
            (
                f"{ANALYTICS_API_URL.rstrip('/')}/internal/"
                "campaigns/deliveries/claim"
            ),
            headers={
                "X-Analytics-Secret": ANALYTICS_INTERNAL_SECRET
            },
            params={
                "batch_size": 50
            }
        )

        response.raise_for_status()
        result = response.json()

    if not isinstance(result, dict):
        raise RuntimeError("Invalid campaign claim response.")

    campaigns = result.get("campaigns")
    finalize_campaigns = result.get("finalize_campaigns")
    claimed_count = result.get("claimed_count")

    if (
        not isinstance(campaigns, list)
        or not isinstance(finalize_campaigns, list)
        or not isinstance(claimed_count, int)
        or isinstance(claimed_count, bool)
        or claimed_count < 0
    ):
        raise RuntimeError("Invalid campaign claim data.")

    return campaigns, finalize_campaigns, claimed_count


async def finalize_campaign(delivery_key: str):
    if not ANALYTICS_INTERNAL_SECRET:
        raise RuntimeError("Internal analytics secret is missing.")

    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(
            (
                f"{ANALYTICS_API_URL.rstrip('/')}/internal/"
                f"campaigns/{delivery_key}/finalize"
            ),
            headers={
                "X-Analytics-Secret": ANALYTICS_INTERNAL_SECRET
            }
        )

        response.raise_for_status()
        result = response.json()

    if not isinstance(result, dict):
        raise RuntimeError("Invalid campaign finalization response.")

    return result


async def recover_stuck_campaign_deliveries():
    if not ANALYTICS_INTERNAL_SECRET:
        raise RuntimeError("Internal analytics secret is missing.")

    total_recovered = 0

    for notification_type in ("broadcast", "individual"):
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                (
                    f"{ANALYTICS_API_URL.rstrip('/')}/internal/"
                    "notification-deliveries/recover"
                ),
                headers={
                    "X-Analytics-Secret": ANALYTICS_INTERNAL_SECRET
                },
                params={
                    "notification_type": notification_type
                }
            )

            response.raise_for_status()
            result = response.json()

        if not isinstance(result, dict):
            raise RuntimeError(
                "Invalid campaign recovery response."
            )

        recovered_count = result.get("recovered_count", 0)

        if (
            not isinstance(recovered_count, int)
            or isinstance(recovered_count, bool)
            or recovered_count < 0
        ):
            raise RuntimeError(
                "Invalid campaign recovery count."
            )

        total_recovered += recovered_count

    print(
        f"Recovered {total_recovered} stuck campaign deliveries."
    )

    return total_recovered


async def run_campaign_delivery_worker():
    if not bot_application:
        raise RuntimeError("Telegram bot application is not ready.")

    total_sent = 0
    total_failed = 0
    total_uncertain = 0
    total_finalized = 0

    definite_telegram_failures = (
        BadRequest,
        Forbidden,
        ChatMigrated,
        InvalidToken,
        RetryAfter,
    )

    print("Starting admin campaign delivery worker...")

    while True:
        campaigns, finalize_campaigns, claimed_count = (
            await claim_campaign_deliveries()
        )

        # Process claimed campaign messages.
        for campaign in campaigns:

            if not isinstance(campaign, dict):
                print("Skipping invalid campaign record.")
                continue

            delivery_key = campaign.get("delivery_key")
            message_text = campaign.get("message_text")
            telegram_ids = campaign.get("telegram_ids")

            if (
                not isinstance(delivery_key, str)
                or not delivery_key
                or not isinstance(message_text, str)
                or not message_text
                or not isinstance(telegram_ids, list)
            ):
                print("Skipping campaign with invalid details.")
                continue

            for telegram_id in telegram_ids:

                if (
                    not isinstance(telegram_id, int)
                    or isinstance(telegram_id, bool)
                    or telegram_id <= 0
                ):
                    print("Skipping campaign recipient with invalid ID.")
                    continue

                try:
                    await bot_application.bot.send_message(
                        chat_id=telegram_id,
                        text=message_text
                    )

                except definite_telegram_failures as exc:
                    print(
                        f"Telegram rejected campaign message for "
                        f"{telegram_id}: {type(exc).__name__}"
                    )

                    try:
                        await mark_reminder_delivery_failed(
                            delivery_key,
                            telegram_id,
                            type(exc).__name__
                        )
                        total_failed += 1

                    except Exception as status_exc:
                        print(
                            f"Could not record failed campaign delivery "
                            f"for {telegram_id}: "
                            f"{type(status_exc).__name__}"
                        )

                    await asyncio.sleep(0.05)
                    continue

                except Exception as exc:
                    print(
                        f"Campaign delivery outcome uncertain for "
                        f"{telegram_id}: {type(exc).__name__}"
                    )

                    try:
                        await mark_reminder_delivery_uncertain(
                            delivery_key,
                            telegram_id,
                            type(exc).__name__
                        )
                        total_uncertain += 1

                    except Exception as status_exc:
                        print(
                            f"Could not record uncertain campaign "
                            f"delivery for {telegram_id}: "
                            f"{type(status_exc).__name__}"
                        )

                    await asyncio.sleep(0.05)
                    continue

                # Telegram accepted the message.
                try:
                    await mark_reminder_delivery_sent(
                        delivery_key,
                        telegram_id
                    )
                    total_sent += 1

                except Exception as exc:
                    print(
                        f"Could not record sent campaign delivery "
                        f"for {telegram_id}: {type(exc).__name__}"
                    )

                    # Leave status as sending.
                    # Recovery will mark it uncertain.

                await asyncio.sleep(0.05)

        # Finalize campaigns that have no pending or sending deliveries.
        for campaign in finalize_campaigns:

            if not isinstance(campaign, dict):
                print("Skipping invalid campaign finalization record.")
                continue

            delivery_key = campaign.get("delivery_key")

            if not isinstance(delivery_key, str) or not delivery_key:
                print("Skipping campaign with invalid finalization key.")
                continue

            try:
                result = await finalize_campaign(delivery_key)

                print(
                    f"Campaign {campaign.get('campaign_id')} "
                    f"finalization result: {result.get('status')}"
                )

                if result.get("status") in (
                    "completed",
                    "partial",
                    "failed",
                    "cancelled",
                ):
                    total_finalized += 1

            except Exception as exc:
                print(
                    f"Campaign finalization failed for "
                    f"{delivery_key}: {type(exc).__name__}"
                )

        # No more pending deliveries to claim.
        if claimed_count == 0:
            break

    print(
        "Campaign delivery worker finished. "
        f"Sent: {total_sent}, "
        f"Failed: {total_failed}, "
        f"Uncertain: {total_uncertain}, "
        f"Finalized: {total_finalized}"
    )

    return {
        "status": "completed",
        "sent": total_sent,
        "failed": total_failed,
        "uncertain": total_uncertain,
        "finalized": total_finalized,
    }


async def run_campaign_delivery_loop():
    print("Admin campaign background loop started.")

    last_recovery = 0

    while True:
        try:
            # Recover interrupted sends periodically.
            # Recovery marks stale sends uncertain, never retries them.
            if asyncio.get_running_loop().time() - last_recovery >= 60:
                recovered = await recover_stuck_campaign_deliveries()
                last_recovery = asyncio.get_running_loop().time()

                if recovered:
                    print(
                        f"Campaign recovery completed: {recovered}"
                    )

            await run_campaign_delivery_worker()

        except asyncio.CancelledError:
            raise

        except Exception as exc:
            print(
                "Campaign delivery loop error:",
                type(exc).__name__
            )

        await asyncio.sleep(15)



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
    telegram_app.add_handler(CommandHandler("settings", settings))

    telegram_app.add_handler(
        CallbackQueryHandler(
            handle_settings_callback,
            pattern=r"^settings\|"
        )
    )

    telegram_app.add_handler(
        CallbackQueryHandler(
            handle_daily_quiz_answer,
            pattern=r"^dq\|"
        )
    )

    # Initialize Telegram application.
    await telegram_app.initialize()

    # Set Telegram command menu.
    await telegram_app.bot.set_my_commands([
        ("start", "Open PrepQuizGuru"),
        ("settings", "Manage notification settings"),
    ])

    # Start Telegram application.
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

    # Start the admin campaign background worker.
    campaign_worker_task = asyncio.create_task(
        run_campaign_delivery_loop()
    )

    print("Admin campaign worker scheduled.")

    try:
        yield

    finally:
        # Stop campaign worker before shutting down Telegram.
        campaign_worker_task.cancel()

        try:
            await campaign_worker_task
        except asyncio.CancelledError:
            print("Admin campaign worker stopped.")

        await telegram_app.stop()
        await telegram_app.shutdown()

        bot_application = None

        print("PrepQuizGuruBot shutdown completed.")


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


@api.post("/internal/scheduler/inactivity-reminders")
async def trigger_inactivity_reminder_scheduler(
    request: Request
):
    if not SCHEDULER_SECRET:
        raise HTTPException(
            status_code=503,
            detail="Scheduler secret is not configured."
        )

    received_secret = request.headers.get(
        "X-Scheduler-Secret",
        ""
    )

    if not hmac.compare_digest(
        received_secret,
        SCHEDULER_SECRET
    ):
        raise HTTPException(
            status_code=403,
            detail="Invalid scheduler authentication."
        )

    try:
        result = await run_inactivity_reminder_delivery()

        return {
            "status": "ok",
            "message": "Inactivity reminder delivery completed.",
            "result": result
        }

    except Exception as exc:
        print(
            "Inactivity reminder scheduler failed:",
            type(exc).__name__
        )

        raise HTTPException(
            status_code=500,
            detail="Inactivity reminder delivery failed."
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
