from aiogram.enums import ParseMode


async def hello(message):
    await message.answer(f"Hello <b>{message.from_user.full_name}</b>", parse_mode=ParseMode.HTML)
