from telegram import InlineKeyboardButton


def button(order_id, shop_id):
    return InlineKeyboardButton("Open", callback_data="order:%s:%s" % (order_id, shop_id))
