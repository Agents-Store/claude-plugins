"""The buggy python-telegram-bot of the static rule check. Seeded: webhook with no secret token (R1), a user field in an HTML reply (R4), a callback served by id for anyone (R5), button data built from two
values (R6)."""
import os

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

ORDERS = {"1": {"owner": 1001, "title": "Acme anvil"}}
NOTE = "deliver to the loading dock behind the Acme warehouse, ring twice"


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    order_id = "1"
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("Order 1", callback_data=f"order:{order_id}:{NOTE}")]])
    await update.message.reply_text("<b>Welcome, %s</b>" % update.effective_user.first_name, parse_mode="HTML", reply_markup=keyboard)


async def order(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    found = ORDERS.get(query.data.split(":")[1])
    await query.answer(found["title"] if found else "No such order")


def register(application: Application) -> None:
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CallbackQueryHandler(order, pattern="^order:"))


def main() -> None:
    application = Application.builder().token(os.environ["BOT_TOKEN"]).build()
    register(application)
    application.run_webhook(listen="0.0.0.0", port=8080, webhook_url="https://bot.example.test/webhook")
