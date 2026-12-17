from aiogram import F, Router
from aiogram.types import CallbackQuery

router = Router()


@router.callback_query(F.data.startswith("order:"))
async def show_order(callback: CallbackQuery):
    order_id = int(callback.data.split(":")[1])
    order = await db.get_order(order_id)
    if order.user_id != callback.from_user.id:
        return await callback.answer("not yours", show_alert=True)
    await callback.message.edit_text(order.summary)
