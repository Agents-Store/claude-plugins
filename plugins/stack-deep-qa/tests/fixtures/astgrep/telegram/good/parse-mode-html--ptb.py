from telegram.constants import ParseMode
from telegram.helpers import escape_markdown


async def hello(update, context):
    await update.message.reply_text("Hello " + escape_markdown(update.effective_user.first_name), parse_mode=ParseMode.HTML)
