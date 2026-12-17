"""Acme Orders, a demo Telegram bot for the live checks of stack-deep-qa: the CLEAN member of the pair (aiogram 3.34.0).

The module exports `dp`, the Dispatcher the plugin's seam tests feed synthetic updates to. Handlers answer through the injected objects (`message.answer`,
`callback.answer`), never through a global bot, so a recording session sees every call. Demo data only.
"""
import html
import os

from aiogram import Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

# the owners of the two demo orders: the two test accounts of a live run (`ORDER_OWNER_A`, `ORDER_OWNER_B`), two demo ids otherwise
ORDERS = {"1": {"owner": int(os.environ.get("ORDER_OWNER_A", "1001")), "title": "Acme anvil"}, "2": {"owner": int(os.environ.get("ORDER_OWNER_B", "1002")), "title": "Acme rocket skates"}}

dp = Dispatcher()


@dp.message(CommandStart())
async def on_start(message: Message) -> None:
    name = message.from_user.first_name if message.from_user else "friend"
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Order 1", callback_data="order:1")]])
    await message.answer("<b>Welcome to Acme Orders, %s</b>" % html.escape(name), parse_mode="HTML", reply_markup=keyboard)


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
    order = ORDERS.get(callback.data.split(":", 1)[1])
    if order is None or order["owner"] != callback.from_user.id:
        await callback.answer("No such order", show_alert=True)
        return
    await callback.answer(order["title"])
