from telegram.constants import ParseMode


async def hello(update, context):
    await update.message.reply_text("Hello " + update.effective_user.first_name, parse_mode=ParseMode.HTML)
