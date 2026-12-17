"""The clean python-telegram-bot of the static rule check: secret token on the webhook, callback owner checked, HTML escaped, short button data."""
import html
import os

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

ORDERS = {"1": {"owner": 1001, "title": "Acme anvil"}}


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("Order 1", callback_data="order:1")]])
    await update.message.reply_text("<b>Welcome, %s</b>" % html.escape(update.effective_user.first_name), parse_mode="HTML", reply_markup=keyboard)


async def order(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    found = ORDERS.get(query.data.split(":", 1)[1])
    if found is None or found["owner"] != update.effective_user.id:
        await query.answer("No such order")
        return
    await query.answer(found["title"])


def register(application: Application) -> None:
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CallbackQueryHandler(order, pattern="^order:"))


def main() -> None:
    application = Application.builder().token(os.environ["BOT_TOKEN"]).build()
    register(application)
    application.run_webhook(listen="0.0.0.0", port=8080, secret_token=os.environ["WEBHOOK_SECRET"], webhook_url="https://bot.example.test/webhook")
