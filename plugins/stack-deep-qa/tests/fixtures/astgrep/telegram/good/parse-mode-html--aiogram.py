import html

from aiogram.enums import ParseMode


async def hello(message):
    await message.answer(f"Hello <b>{html.escape(message.from_user.full_name)}</b>", parse_mode=ParseMode.HTML)
    await message.answer("<b>Welcome</b>", parse_mode=ParseMode.HTML)
