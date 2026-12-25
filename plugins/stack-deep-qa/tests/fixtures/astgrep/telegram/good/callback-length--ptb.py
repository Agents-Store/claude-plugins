from telegram import InlineKeyboardButton


def button(order_id):
    return InlineKeyboardButton("Open", callback_data="order:%s" % order_id)
