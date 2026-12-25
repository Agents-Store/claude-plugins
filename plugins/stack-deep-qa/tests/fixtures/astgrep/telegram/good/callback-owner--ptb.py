async def button(update, context):
    query = update.callback_query
    order = await repo.get_order(int(query.data.split(":")[1]))
    if order.owner_id != update.effective_user.id:
        return
    await query.edit_message_text(order.summary)


async def unrelated(update, context):
    row = await repo.get_order(int(update.message.text))
    await update.message.reply_text(row.summary)
