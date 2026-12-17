async def button(update, context):
    query = update.callback_query
    order = await repo.get_order(int(query.data.split(":")[1]))
    await query.edit_message_text(order.summary)
