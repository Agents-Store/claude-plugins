from aiogram.types import InlineKeyboardButton


def button(order_id):
    return InlineKeyboardButton(text="Open", callback_data=f"order:{order_id}")


def fixed():
    return InlineKeyboardButton(text="Menu", callback_data="menu")
