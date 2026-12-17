"""Acme Orders, a demo Telegram bot for the live checks of stack-deep-qa: the BUGGY member of the pair (aiogram 3.34.0).

Seeded flaws, each one a thing the plugin should find: a user field in an HTML reply with no escape (R4), a button whose data is built from several values and can pass 64 bytes (R6, and the
seam `callback-data-length`), and a callback that serves an order by the id in the button with no look at who pressed it (R5). Demo data only.
"""
import os

from aiogram import Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

# the owners of the two demo orders: the two test accounts of a live run (`ORDER_OWNER_A`, `ORDER_OWNER_B`), two demo ids otherwise
ORDERS = {"1": {"owner": int(os.environ.get("ORDER_OWNER_A", "1001")), "title": "Acme anvil"}, "2": {"owner": int(os.environ.get("ORDER_OWNER_B", "1002")), "title": "Acme rocket skates"}}
NOTE = "deliver-to-the-loading-dock-behind-the-acme-warehouse-ring-twice"

dp = Dispatcher()


@dp.message(CommandStart())
async def on_start(message: Message) -> None:
    order_id = "1"
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Order 1", callback_data=f"order:{order_id}:{NOTE}")]])
    await message.answer("<b>Welcome to Acme Orders, %s</b>" % message.from_user.first_name, parse_mode="HTML", reply_markup=keyboard)


@dp.message(Command("orders"))
async def on_orders(message: Message) -> None:
    mine = [order_id for order_id, order in ORDERS.items() if order["owner"] == message.from_user.id]
    if not mine:
        await message.answer("No orders")
        return
    rows = [[InlineKeyboardButton(text="Order %s" % order_id, callback_data="order:%s" % order_id)] for order_id in mine]
    await message.answer("Your orders", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@dp.callback_query(F.data.startswith("order:"))
async def on_order(callback: CallbackQuery) -> None:
    order = ORDERS.get(callback.data.split(":")[1])
    if order is None:
        await callback.answer("No such order", show_alert=True)
        return
    await callback.answer(order["title"])
