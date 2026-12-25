from aiogram.types import InlineKeyboardButton


def button(order_id, shop_id, user_id):
    return InlineKeyboardButton(text="Open", callback_data=f"order:{order_id}:{shop_id}:{user_id}")
